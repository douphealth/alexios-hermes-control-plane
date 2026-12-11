"""An in-memory WordPress REST double for adapter tests (posts only, edit context)."""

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

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path.endswith("/wp/v2/posts"):
            slug = request.url.params.get("slug")
            return httpx.Response(200, json=[self.item()] if slug == "best-running-shoes" else [])
        if request.method == "GET" and path.endswith("/wp/v2/pages"):
            return httpx.Response(200, json=[])
        if path.endswith("/wp/v2/posts/7") and request.method == "GET":
            return httpx.Response(200, json=self.item())
        if path.endswith("/wp/v2/posts/7") and request.method == "POST":
            body = json.loads(request.content)
            self.posts.append(body)
            failure, self.post_failure = self.post_failure, None
            if failure and failure[0] == "raise":
                raise failure[1]
            if failure and failure[0] == "status":
                return httpx.Response(int(failure[1]), json={"code": "error"})
            self.edit(title=body.get("title"), content=body.get("content"))
            if failure and failure[0] == "apply_then_raise":
                raise failure[1]
            return httpx.Response(200, json=self.item())
        return httpx.Response(404, json={"code": "rest_no_route"})

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))
