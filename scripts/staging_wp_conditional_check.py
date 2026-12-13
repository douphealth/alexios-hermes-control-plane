#!/usr/bin/env python3
"""Prove the hermes-cw conditional-write protocol against the staging WordPress.

    scripts/staging_wp_conditional_check.py <state_dir>

Reads <state_dir>/credentials.json written by scripts/staging_wp_up.sh, prints one PASS/FAIL
line per check and exits 1 if any check failed. Standard library only. It rewrites the title
and content of the fixture post and page; staging_wp_up.sh resets them.
"""

from __future__ import annotations

import base64
import hashlib
import json
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

HEADER = "X-Hermes-If-Match"
ACK_HEADER = "X-Hermes-CW"
ACK_VALUE = "checked;v=1"
DELAY_HEADER = "X-Hermes-Staging-Delay-Ms"  # staging-only test hook, see deploy/staging-wordpress
PLUGIN_FILE = (
    Path(__file__).resolve().parent.parent
    / "wordpress"
    / "mu-plugins"
    / "hermes-conditional-writes.php"
)


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass
class Resp:
    status: int
    headers: dict[str, str]
    body: Any
    elapsed: float = 0.0

    @property
    def code(self) -> str | None:
        return self.body.get("code") if isinstance(self.body, dict) else None

    @property
    def data(self) -> dict[str, Any]:
        data = self.body.get("data") if isinstance(self.body, dict) else None
        return data if isinstance(data, dict) else {}

    @property
    def ack(self) -> str | None:
        return self.headers.get(ACK_HEADER.lower())


@dataclass
class Client:
    base_url: str
    auth: str
    opener: urllib.request.OpenerDirector = field(init=False)

    def __post_init__(self) -> None:
        host = urllib.parse.urlsplit(self.base_url).hostname or ""
        loopback = host in {"127.0.0.1", "localhost", "::1"}
        # The staging site is local; never send it (or its credentials) through a proxy.
        handlers = [urllib.request.ProxyHandler({})] if loopback else []
        self.opener = urllib.request.build_opener(*handlers)

    def call(
        self,
        method: str,
        route: str,
        body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        *,
        authed: bool = True,
        query: dict[str, str] | None = None,
    ) -> Resp:
        url = f"{self.base_url}/wp-json{route}"
        if query:
            url += "?" + urllib.parse.urlencode(query)
        req = urllib.request.Request(url, method=method)
        req.add_header("Accept", "application/json")
        if authed:
            req.add_header("Authorization", self.auth)
        for name, value in (headers or {}).items():
            req.add_header(name, value)
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            req.add_header("Content-Type", "application/json")
        started = time.monotonic()
        try:
            with self.opener.open(req, data=data, timeout=60) as res:
                status, raw, hdrs = res.status, res.read(), res.headers
        except urllib.error.HTTPError as exc:
            status, raw, hdrs = exc.code, exc.read(), exc.headers
        elapsed = time.monotonic() - started
        try:
            parsed: Any = json.loads(raw.decode("utf-8")) if raw else None
        except ValueError:
            parsed = raw.decode("utf-8", "replace")
        return Resp(status, {k.lower(): v for k, v in hdrs.items()}, parsed, elapsed)

    def raw(self, rest_base: str, post_id: int) -> tuple[str, str]:
        res = self.call("GET", f"/wp/v2/{rest_base}/{post_id}", query={"context": "edit"})
        if res.status != 200:
            raise RuntimeError(f"GET {rest_base}/{post_id} context=edit -> {res.status}")
        return res.body["title"]["raw"], res.body["content"]["raw"]

    def precondition(self, rest_base: str, post_id: int, fields: tuple[str, ...]) -> str:
        title, content = self.raw(rest_base, post_id)
        current = {"title": sha256(title), "content": sha256(content)}
        return ";".join(f"{name}={current[name]}" for name in fields)

    def write(
        self,
        rest_base: str,
        post_id: int,
        body: dict[str, Any],
        if_match: str | None = None,
        extra: dict[str, str] | None = None,
    ) -> Resp:
        headers = dict(extra or {})
        if if_match is not None:
            headers[HEADER] = if_match
        return self.call("POST", f"/wp/v2/{rest_base}/{post_id}", body, headers)


class Checks:
    def __init__(self) -> None:
        self.failed = 0

    def report(self, name: str, problems: list[str], detail: str = "") -> None:
        if problems:
            self.failed += 1
            print(f"FAIL {name}: " + "; ".join(problems), flush=True)
        else:
            print(f"PASS {name}" + (f" ({detail})" if detail else ""), flush=True)

    def run(self, name: str, fn: Any) -> None:
        try:
            problems, detail = fn()
        except Exception as exc:  # a crashed check is a failed check, keep going
            problems, detail = [f"{type(exc).__name__}: {exc}"], ""
        self.report(name, problems, detail)


def expect(problems: list[str], ok: bool, message: str) -> None:
    if not ok:
        problems.append(message)


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(f"usage: {argv[0]} <state_dir>", file=sys.stderr)
        return 2
    creds = json.loads((Path(argv[1]) / "credentials.json").read_text(encoding="utf-8"))
    token = base64.b64encode(
        f"{creds['username']}:{creds['application_password']}".encode()
    ).decode("ascii")
    wp = Client(creds["base_url"].rstrip("/"), f"Basic {token}")
    post_id, page_id = int(creds["post_id"]), int(creds["page_id"])
    stamp = time.strftime("%H%M%S")
    checks = Checks()

    def a_capabilities() -> tuple[list[str], str]:
        p: list[str] = []
        res = wp.call("GET", "/hermes-cw/v1/capabilities")
        body = res.body if isinstance(res.body, dict) else {}
        expect(p, res.status == 200, f"authed status {res.status}, want 200")
        expect(p, body.get("protocol") == "hermes-cw", f"protocol {body.get('protocol')!r}")
        expect(p, body.get("version") == 1, f"version {body.get('version')!r}")
        expect(p, "if-match-sha256" in (body.get("features") or []), "feature missing")
        deployed = body.get("plugin_sha256")
        if PLUGIN_FILE.exists():
            local = hashlib.sha256(PLUGIN_FILE.read_bytes()).hexdigest()
            expect(p, deployed == local, f"plugin_sha256 {deployed} != repo file {local}")
        anon = wp.call("GET", "/hermes-cw/v1/capabilities", authed=False)
        expect(p, anon.status == 401, f"anonymous status {anon.status}, want 401")
        return p, f"200 authed, 401 anonymous, plugin_sha256={str(deployed)[:12]}… matches repo"

    def b_correct_hashes() -> tuple[list[str], str]:
        p: list[str] = []
        pre = wp.precondition("posts", post_id, ("title", "content"))
        new_title = f"CW title b {stamp}"
        new_content = f"<p>CW content b {stamp}</p>"
        res = wp.write("posts", post_id, {"title": new_title, "content": new_content}, pre)
        expect(p, res.status == 200, f"status {res.status} {res.code}, want 200")
        title, content = wp.raw("posts", post_id)
        expect(p, title == new_title, f"title is {title!r}")
        expect(p, content == new_content, f"content is {content!r}")
        return p, "200, title and content changed"

    def c_stale_hash() -> tuple[list[str], str]:
        p: list[str] = []
        stale = f"title={sha256('not the title')};content={sha256('not the content')}"
        before = wp.raw("posts", post_id)
        res = wp.write("posts", post_id, {"content": "<p>must not land</p>"}, stale)
        expect(p, res.status == 412, f"status {res.status}, want 412")
        expect(p, res.code == "hermes_precondition_failed", f"code {res.code}")
        expect(p, res.data.get("field") == "title", f"field {res.data.get('field')!r}")
        expect(
            p,
            res.data.get("current_sha256") == sha256(before[0]),
            "current_sha256 is not the stored title's hash",
        )
        expect(p, wp.raw("posts", post_id) == before, "post changed")
        return p, "412 hermes_precondition_failed, field=title, post unchanged"

    def d_malformed() -> tuple[list[str], str]:
        p: list[str] = []
        good = "a" * 64
        bad = [
            "",
            "title=abc",
            f"title={good.upper()}",
            f"excerpt={good}",
            f"title={good};",
            f"title={good};title={good}",
            f"title={good},content={good}",
            f"title={good}0",
        ]
        before = wp.raw("posts", post_id)
        for value in bad:
            res = wp.write("posts", post_id, {"title": "must not land"}, value)
            if res.status != 400 or res.code != "hermes_bad_precondition":
                p.append(f"{value!r} -> {res.status} {res.code}")
        expect(p, wp.raw("posts", post_id) == before, "post changed")
        return p, f"{len(bad)} malformed variants -> 400 hermes_bad_precondition, post unchanged"

    def e_no_header() -> tuple[list[str], str]:
        p: list[str] = []
        new_content = f"<p>CW content e {stamp}</p>"
        res = wp.write("posts", post_id, {"content": new_content})
        expect(p, res.status == 200, f"status {res.status} {res.code}, want 200")
        expect(p, wp.raw("posts", post_id)[1] == new_content, "content not changed")
        return p, "plain update 200, content changed"

    def f_concurrent() -> tuple[list[str], str]:
        p: list[str] = []
        rounds = 10
        for rnd in range(1, rounds + 1):
            pre = wp.precondition("posts", post_id, ("title", "content"))
            barrier = threading.Barrier(2)
            results: dict[str, Resp] = {}

            def writer(
                tag: str,
                pre: str = pre,
                rnd: int = rnd,
                barrier: threading.Barrier = barrier,
                results: dict[str, Resp] = results,
            ) -> None:
                body = {"content": f"<p>round {rnd} writer {tag}</p>"}
                barrier.wait()
                results[tag] = wp.write("posts", post_id, body, pre)

            threads = [threading.Thread(target=writer, args=(t,)) for t in ("A", "B")]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            statuses = sorted(r.status for r in results.values())
            if statuses != [200, 412]:
                p.append(f"round {rnd}: {statuses}")
                continue
            winner = next(tag for tag, r in results.items() if r.status == 200)
            final = wp.raw("posts", post_id)[1]
            if final != f"<p>round {rnd} writer {winner}</p>":
                p.append(f"round {rnd}: winner {winner} but content {final!r}")
        return p, f"{rounds}/{rounds} rounds exactly one 200 and one 412, winner's content stored"

    def g_pages() -> tuple[list[str], str]:
        p: list[str] = []
        pre = wp.precondition("pages", page_id, ("title", "content"))
        new_content = f"<p>CW page content g {stamp}</p>"
        res = wp.write("pages", page_id, {"content": new_content}, pre)
        expect(p, res.status == 200, f"conditional status {res.status} {res.code}, want 200")
        expect(p, wp.raw("pages", page_id)[1] == new_content, "page content not changed")
        before = wp.raw("pages", page_id)
        res = wp.write("pages", page_id, {"content": "<p>must not land</p>"}, pre)
        expect(p, res.status == 412, f"stale status {res.status}, want 412")
        expect(p, res.data.get("field") == "content", f"field {res.data.get('field')!r}")
        expect(p, wp.raw("pages", page_id) == before, "page changed by stale write")
        # The post route must not guard (or reveal) a page.
        res = wp.write("posts", page_id, {"content": "x"}, pre)
        expect(p, res.status == 404, f"page via /posts/ -> {res.status}, want 404")
        return p, "200 with fresh hashes, 412 with stale, 404 via /posts/"

    def h_title_only() -> tuple[list[str], str]:
        p: list[str] = []
        pre = wp.precondition("posts", post_id, ("title",))
        # Content changes under us; a title-only precondition must not care.
        wp.write("posts", post_id, {"content": f"<p>CW content h {stamp}</p>"})
        new_title = f"CW title h {stamp}"
        res = wp.write("posts", post_id, {"title": new_title}, pre)
        expect(p, res.status == 200, f"status {res.status} {res.code}, want 200")
        expect(p, wp.raw("posts", post_id)[0] == new_title, "title not changed")
        res = wp.write("posts", post_id, {"title": "must not land"}, pre)
        expect(p, res.status == 412, f"stale title-only status {res.status}, want 412")
        expect(p, res.data.get("field") == "title", f"field {res.data.get('field')!r}")
        expect(p, wp.raw("posts", post_id)[0] == new_title, "title changed by stale write")
        return p, "200 despite a content change, then 412 field=title"

    def i_ack_header() -> tuple[list[str], str]:
        p: list[str] = []
        pre = wp.precondition("posts", post_id, ("title", "content"))
        res = wp.write("posts", post_id, {"content": f"<p>CW content i {stamp}</p>"}, pre)
        expect(p, res.status == 200, f"conditional status {res.status}, want 200")
        expect(p, res.ack == ACK_VALUE, f"conditional 200 {ACK_HEADER}={res.ack!r}")
        res = wp.write("posts", post_id, {"content": "<p>must not land</p>"}, pre)
        expect(p, res.status == 412, f"stale status {res.status}, want 412")
        expect(p, res.ack == ACK_VALUE, f"412 {ACK_HEADER}={res.ack!r}")
        res = wp.write("posts", post_id, {"content": f"<p>CW content i2 {stamp}</p>"})
        expect(p, res.status == 200, f"plain status {res.status}, want 200")
        expect(p, res.ack is None, f"plain write carries {ACK_HEADER}={res.ack!r}")
        return p, f"{ACK_HEADER}: {ACK_VALUE} on conditional 200 and 412, absent without header"

    def j_last_moment_recheck() -> tuple[list[str], str]:
        # Hold a conditional write after its rest_pre_dispatch check (staging delay hook), land
        # an unconditional write meanwhile, and require the wp_insert_post re-check to refuse.
        p: list[str] = []
        pre = wp.precondition("posts", post_id, ("title", "content"))
        held: dict[str, Resp] = {}
        delay_ms = 2000

        def slow_writer() -> None:
            held["res"] = wp.write(
                "posts",
                post_id,
                {"content": "<p>stale conditional write</p>"},
                pre,
                {DELAY_HEADER: str(delay_ms)},
            )

        thread = threading.Thread(target=slow_writer)
        thread.start()
        time.sleep(0.7)
        sneaky = f"<p>unconditional write j {stamp}</p>"
        plain = wp.write("posts", post_id, {"content": sneaky})
        thread.join()
        res = held["res"]
        expect(p, plain.status == 200, f"unconditional status {plain.status}, want 200")
        expect(p, res.elapsed >= delay_ms / 1000, f"held write took {res.elapsed:.2f}s (no delay?)")
        expect(p, res.status == 412, f"held status {res.status} {res.code}, want 412")
        expect(p, res.data.get("stage") == "pre_write", f"stage {res.data.get('stage')!r}")
        expect(p, res.data.get("current_sha256") == sha256(sneaky), "current_sha256 mismatch")
        expect(p, res.ack == ACK_VALUE, f"412 {ACK_HEADER}={res.ack!r}")
        expect(p, wp.raw("posts", post_id)[1] == sneaky, "unconditional write was overwritten")
        return p, "412 stage=pre_write, the racing unconditional write survived"

    def k_no_leak() -> tuple[list[str], str]:
        p: list[str] = []
        pre = wp.precondition("posts", post_id, ("title", "content"))
        stale = f"title={sha256('x')};content={sha256('y')}"
        for label, value in (("fresh", pre), ("stale", stale)):
            res = wp.call(
                "POST", f"/wp/v2/posts/{post_id}", {"content": "x"}, {HEADER: value}, authed=False
            )
            expect(p, res.status == 401, f"anonymous {label} -> {res.status}, want 401")
            expect(p, "current_sha256" not in res.data, f"anonymous {label} leaked a hash")
            expect(p, res.ack is None, f"anonymous {label} carries {ACK_HEADER}")
        res = wp.call("POST", "/wp/v2/posts", {"title": "x"}, {HEADER: pre})
        expect(
            p,
            res.status == 400 and res.code == "hermes_precondition_unsupported",
            f"create with precondition -> {res.status} {res.code}, want 400 unsupported",
        )
        return p, "anonymous -> 401 without hash or ack; unguardable write -> 400"

    def l_batch() -> tuple[list[str], str]:
        # /batch/v1 runs sub-requests in sequence through the same filters, with cloned requests.
        p: list[str] = []
        pre = wp.precondition("posts", post_id, ("title", "content"))

        def sub(n: int) -> dict[str, Any]:
            return {
                "method": "POST",
                "path": f"/wp/v2/posts/{post_id}",
                "body": {"content": f"<p>CW batch {n} {stamp}</p>"},
                "headers": {HEADER: pre},
            }

        res = wp.call("POST", "/batch/v1", {"requests": [sub(1), sub(2)]})
        responses = res.body.get("responses") if isinstance(res.body, dict) else None
        if not isinstance(responses, list) or len(responses) != 2:
            return [f"no batch responses (status {res.status} {res.code})"], ""
        got = [(r.get("status"), (r.get("headers") or {}).get(ACK_HEADER)) for r in responses]
        expect(p, got == [(200, ACK_VALUE), (412, ACK_VALUE)], f"sub-responses {got}")
        final = wp.raw("posts", post_id)[1]
        expect(p, final == f"<p>CW batch 1 {stamp}</p>", f"content {final!r}")
        return p, "sub-requests 200 then 412, both acknowledged, first write kept"

    checks.run("(a) capabilities route", a_capabilities)
    checks.run("(b) correct hashes update", b_correct_hashes)
    checks.run("(c) stale hash refused", c_stale_hash)
    checks.run("(d) malformed header refused", d_malformed)
    checks.run("(e) no header is backward compatible", e_no_header)
    checks.run("(f) concurrent conditional writers", f_concurrent)
    checks.run("(g) pages route", g_pages)
    checks.run("(h) title-only precondition", h_title_only)
    checks.run("(i) X-Hermes-CW acknowledgement header", i_ack_header)
    checks.run("(j) last-moment re-check in wp_insert_post", j_last_moment_recheck)
    checks.run("(k) no permission loosening or leak", k_no_leak)
    checks.run("(l) batch API sub-requests", l_batch)

    print(f"{'FAILED' if checks.failed else 'ALL PASSED'}: {checks.failed} failing check(s)")
    return 1 if checks.failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
