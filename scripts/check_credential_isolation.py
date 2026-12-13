#!/usr/bin/env python3
"""Report secrets that sit in an env file their service should not read (names only, never values).

docker-compose.yml loads `.env` into every service, `.env.worker` into the worker and scheduler,
and `.env.api` into the API. A worker secret in `.env` or `.env.api` reaches the API process; an
API secret in `.env.worker` reaches the workers. Exit 1 when anything is misplaced and --strict.
"""

import sys
from pathlib import Path

WORKER_ONLY = {
    "WORDPRESS_SITES_JSON",
    "WORDPRESS_STAGING_SITES_JSON",
    "OPENAI_API_KEY",
    "GLM_API_KEY",
    "GLM_FLASH_API_KEY",
    "DEEPSEEK_API_KEY",
    "AXIOM_CC_TOKEN",
    "INDEX_ENGINE_READ_TOKEN",
    "COORDINATION_TOKEN",
}
API_ONLY = {"API_TOKENS_JSON", "TELEGRAM_WEBHOOK_SECRET"}


def names(path: Path) -> set[str]:
    if not path.exists():
        return set()
    found = set()
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.removeprefix("export ").strip()
        if value.strip().strip("'\""):  # an empty assignment holds no secret
            found.add(key)
    return found


def main(argv: list[str]) -> int:
    root = Path(argv[1]) if len(argv) > 1 and not argv[1].startswith("--") else Path(".")
    strict = "--strict" in argv
    shared, worker, api = (
        names(root / ".env"),
        names(root / ".env.worker"),
        names(root / ".env.api"),
    )
    problems = [
        f".env holds {k} (worker-only): move it to .env.worker"
        for k in sorted(shared & WORKER_ONLY)
    ]
    problems += [
        f".env holds {k} (API-only): move it to .env.api" for k in sorted(shared & API_ONLY)
    ]
    problems += [f".env.api holds {k} (worker-only)" for k in sorted(api & WORKER_ONLY)]
    problems += [f".env.worker holds {k} (API-only)" for k in sorted(worker & API_ONLY)]
    for problem in problems:
        print(f"CREDENTIAL_ISOLATION: {problem}")
    if not problems:
        print("CREDENTIAL_ISOLATION: ok")
    return 1 if problems and strict else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
