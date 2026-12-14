"""Bounded, cached reads of files committed to a sibling engine's public GitHub repository.

Every sibling engine (ACE, the AEO Engine, the Index Engine) publishes what it measured and what it
changed as files on its repository's main branch. Hermes reads them over
raw.githubusercontent.com; it never writes to them. A read is:
* streamed and capped at `max_bytes` (ExportTooLarge, nothing larger held in memory);
* cached per process for `cache_seconds` in the caller's own cache dict;
* sent with an optional read-only token (never logged, never part of an error);
* addressed by a URL built from a validated `owner/name` repository and a relative path, so a
  repository name or site key that comes from data cannot leave raw.githubusercontent.com or climb
  out of the repository (`raw_url`). The host is fixed, redirects are not followed
  (services/http.shared_client), and only status 200 yields a body; 404 means "not published".
"""

import re
import time

import httpx

RAW = "https://raw.githubusercontent.com/{repo}/main/{path}"
MAX_BYTES = 2_000_000
CACHE_SECONDS = 600
_REPO = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}")
_SEGMENT = re.compile(r"[A-Za-z0-9._-]{1,200}")

Cache = dict[str, tuple[float, int, bytes | None]]


class ExportTooLarge(ValueError):
    pass


def raw_url(repo: str, path: str) -> str:
    """The raw.githubusercontent.com URL of `path` on `repo`'s main branch.

    Raises ValueError when the repository is not `owner/name` or the path has an empty, dot-only
    or otherwise unsafe segment (".." included)."""
    if not _REPO.fullmatch(repo) or not repo.split("/", 1)[1].strip("."):
        raise ValueError("repository must be owner/name")
    segments = path.split("/")
    if not all(_SEGMENT.fullmatch(s) and s.strip(".") for s in segments):
        raise ValueError("unsafe repository path")
    return RAW.format(repo=repo, path=path)


async def fetch_bounded(
    client: httpx.AsyncClient,
    url: str,
    token: str | None,
    *,
    cache: Cache,
    max_bytes: int = MAX_BYTES,
    cache_seconds: float = CACHE_SECONDS,
    label: str | None = None,
) -> tuple[int, bytes | None]:
    """(status, body) for one committed file, bounded to `max_bytes`; 404 means not published.

    Raises ExportTooLarge past the cap and httpx.HTTPError on transport failures; neither message
    carries the token or the full URL (only `label`, by default the path after /main/)."""
    hit = cache.get(url)
    if hit and time.monotonic() - hit[0] < cache_seconds:
        return hit[1], hit[2]
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with client.stream("GET", url, headers=headers) as response:
        if response.status_code != 200:
            result: tuple[int, bytes | None] = (response.status_code, None)
        else:
            chunks: list[bytes] = []
            size = 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > max_bytes:
                    name = label if label is not None else url.split("/main/", 1)[-1]
                    raise ExportTooLarge(f"{name} exceeds {max_bytes} bytes")
                chunks.append(chunk)
            result = (200, b"".join(chunks))
    cache[url] = (time.monotonic(), *result)
    return result
