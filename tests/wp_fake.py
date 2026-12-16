"""An in-memory WordPress REST double for adapter tests (posts only, edit context).

`conditional=True` emulates the hermes-cw mu-plugin (wordpress/mu-plugins): a capabilities route
and `X-Hermes-If-Match` compare-and-set with 412 on mismatch and an `X-Hermes-CW` confirmation.
"""

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

import httpx

STAGING_HOST = "staging.gearuptofit.com"
PUBLIC = "https://gearuptofit.com"
TARGET = f"{PUBLIC}/best-running-shoes/"
PRODUCTION_SITES = json.dumps(
    [
        {
            "site_id": "gearuptofit.com",
            "base_url": PUBLIC,
            "public_url": PUBLIC,
            "username": "u",
            "application_password": "prod-secret",
        }
    ]
)
STAGING_SITES = json.dumps(
    [
        {
            "site_id": "gearuptofit.com",
            "base_url": f"https://{STAGING_HOST}",
            "public_url": PUBLIC,
            "username": "u",
            "application_password": "staging-secret",
        }
    ]
)


@dataclass
class FakeWordPress:
    host: str = STAGING_HOST
    title: str = "Best Running Shoes"
    content: str = (
        '<p>Intro</p>[affiliate_box id="1"]<a href="https://amzn.to/x?tag=papalex-20">x</a>'
    )
    link: str | None = None
    modified_gmt: str = "2026-12-01T00:00:00"
    # Failure injection for the next POST: ("raise", exc), ("status", code) or
    # ("apply_then_raise", exc) for a write that lands but whose response is lost.
    post_failure: tuple[str, Any] | None = None
    posts: list[dict[str, Any]] = field(default_factory=list)
    conditional: bool = True
    # An edit by someone else that lands just before the next POST is processed (a race).
    concurrent_edit: dict[str, str] | None = None

    def item(self) -> dict[str, Any]:
        return {
            "id": 7,
            "slug": "best-running-shoes",
            "status": "publish",
            "link": self.link or f"https://{self.host}/best-running-shoes/",
            "modified_gmt": self.modified_gmt,
            "title": {"raw": self.title, "rendered": self.title},
            "content": {"raw": self.content, "rendered": self.content},
        }

    def edit(self, *, title: str | None = None, content: str | None = None) -> None:
        if title is not None:
            self.title = title
        if content is not None:
            self.content = content
        self.modified_gmt = f"2026-12-01T00:00:{len(self.posts) + 10:02d}"

    def _precondition_failed(self, header: str) -> bool:
        current = {
            "title": hashlib.sha256(self.title.encode()).hexdigest(),
            "content": hashlib.sha256(self.content.encode()).hexdigest(),
        }
        for part in header.split(";"):
            name, _, digest = part.partition("=")
            if current.get(name.strip()) != digest.strip():
                return True
        return False

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/hermes-cw/v1/capabilities") and self.conditional:
            return httpx.Response(
                200,
                json={"protocol": "hermes-cw", "version": 1, "features": ["if-match-sha256"]},
            )
        if request.method == "GET" and path.endswith("/wp/v2/posts"):
            slug = request.url.params.get("slug")
            return httpx.Response(200, json=[self.item()] if slug == "best-running-shoes" else [])
        if request.method == "GET" and path.endswith("/wp/v2/pages"):
            return httpx.Response(200, json=[])
        if path.endswith("/wp/v2/posts/7") and request.method == "GET":
            return httpx.Response(200, json=self.item())
        if path.endswith("/wp/v2/posts/7") and request.method == "POST":
            body = json.loads(request.content)
            if self.concurrent_edit is not None:
                edit, self.concurrent_edit = self.concurrent_edit, None
                self.edit(**edit)
            header = request.headers.get("X-Hermes-If-Match")
            confirm = {"X-Hermes-CW": "checked;v=1"} if header and self.conditional else {}
            if header and self.conditional and self._precondition_failed(header):
                return httpx.Response(
                    412, json={"code": "hermes_precondition_failed"}, headers=confirm
                )
            self.posts.append(body)
            failure, self.post_failure = self.post_failure, None
            if failure and failure[0] == "raise":
                raise failure[1]
            if failure and failure[0] == "status":
                return httpx.Response(int(failure[1]), json={"code": "error"})
            if failure and failure[0] == "ignore":  # 200 but nothing stored (a broken filter)
                return httpx.Response(200, json=self.item(), headers=confirm)
            self.edit(title=body.get("title"), content=body.get("content"))
            if failure and failure[0] == "apply_then_raise":
                raise failure[1]
            return httpx.Response(200, json=self.item(), headers=confirm)
        return httpx.Response(404, json={"code": "rest_no_route"})

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))
