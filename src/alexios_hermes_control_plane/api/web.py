"""Operator console: one static page (api/console/) and its browser session.

GET /console serves the page; it signs in by posting an API token once to /console/session, which
checks it exactly as bearer authentication does and opens a server-side session (HttpOnly,
SameSite=Strict cookie; api/security.py). The page then calls the same /v1 endpoints as any other
client, with the same scopes. No data is rendered on the server.
"""

from functools import lru_cache
from importlib import resources
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field

from alexios_hermes_control_plane.api import security
from alexios_hermes_control_plane.config import get_settings

router = APIRouter(include_in_schema=False)

CONTENT_SECURITY_POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
)
CONSOLE_HEADERS = {
    "Content-Security-Policy": CONTENT_SECURITY_POLICY,
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
}
_ASSETS = {
    "index.html": "text/html; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
    "app.css": "text/css; charset=utf-8",
}


def is_console_path(path: str) -> bool:
    return path == "/console" or path.startswith("/console/")


@lru_cache
def asset(name: str) -> bytes:
    """A console file shipped inside the package (included in the wheel)."""
    if name not in _ASSETS:
        raise KeyError(name)
    root = resources.files("alexios_hermes_control_plane")
    return root.joinpath("api", "console", name).read_bytes()


def _asset_response(name: str) -> Response:
    return Response(asset(name), media_type=_ASSETS[name])


@router.get("/console")
async def console_page() -> Response:
    return _asset_response("index.html")


@router.get("/console/app.js")
async def console_script() -> Response:
    return _asset_response("app.js")


@router.get("/console/app.css")
async def console_styles() -> Response:
    return _asset_response("app.css")


class SignInRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str = Field(min_length=1, max_length=512)


def _session_body(session: security.ConsoleSession) -> dict[str, Any]:
    return {
        "authenticated": True,
        "principal": session.principal.name,
        "scopes": sorted(session.principal.scopes),
        "csrf_token": session.csrf_token,
        "expires_at": session.expires_at.isoformat(),
    }


def _secure_cookie(request: Request) -> bool:
    return request.url.scheme == "https" or get_settings().is_production


@router.get("/console/session")
async def session_status(request: Request) -> dict[str, Any]:
    """The signed-in principal, its scopes and the CSRF token for this browser, or
    authenticated=false (a page load is not an error)."""
    session = await security.load_session(
        get_settings(), request.cookies.get(security.SESSION_COOKIE)
    )
    if session is None:
        return {"authenticated": False}
    request.state.principal = session.principal.name
    return _session_body(session)


@router.post("/console/session", status_code=status.HTTP_201_CREATED)
async def sign_in(request: Request, payload: SignInRequest, response: Response) -> dict[str, Any]:
    settings = get_settings()
    security.check_origin(request)
    address = security.client_address(request)
    retry = security.limiter.check(f"addr:{address}", settings.api_rate_limit_per_minute * 2)
    if retry is None:
        retry = await security.shared_rate_limit(
            f"console-sign-in:{address}", settings.console_sign_in_per_minute
        )
    if retry is not None:
        raise HTTPException(429, "Too many sign-in attempts", headers={"Retry-After": str(retry)})
    principal, digest = security.authenticate_with_digest(settings, f"Bearer {payload.token}")
    request.state.principal = principal.name
    previous = request.cookies.get(security.SESSION_COOKIE)
    if previous:
        await security.revoke_session(previous)
    session_id, session = await security.open_session(principal, digest)
    response.set_cookie(
        security.SESSION_COOKIE,
        session_id,
        max_age=security.SESSION_TTL_SECONDS,
        path="/",
        secure=_secure_cookie(request),
        httponly=True,
        samesite="strict",
    )
    return _session_body(session)


@router.delete("/console/session")
async def sign_out(request: Request, response: Response) -> dict[str, Any]:
    settings = get_settings()
    session_id = request.cookies.get(security.SESSION_COOKIE) or ""
    session = await security.load_session(settings, session_id)
    if session is None:
        raise HTTPException(401, "No active console session")
    request.state.principal = session.principal.name
    security.check_csrf(request, session)
    await security.revoke_session(session_id)
    response.delete_cookie(
        security.SESSION_COOKIE,
        path="/",
        secure=_secure_cookie(request),
        httponly=True,
        samesite="strict",
    )
    return {"signed_out": True}
