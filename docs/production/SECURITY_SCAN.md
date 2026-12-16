# Dependency and container scans (2026-12-13)

## Python dependencies

`pip-audit --strict --no-deps --disable-pip -r requirements/runtime.lock` and the same on
`requirements/dev.lock`: **no known vulnerabilities** (PyPI advisory database, 2026-12-13).

## Container image

Grype 0.122.1, vulnerability DB v6.1.10 built 2026-12-13T06:22Z, image built from this branch's
Dockerfile (`python:3.12.16-slim-bookworm`, hash-locked runtime lock, uid 10001, `pip check` clean).

| Severity | Before (base image as published) | After (`apt-get upgrade` layer) | After, fix available |
|---|---|---|---|
| Critical | 3 | 3 | 0 |
| High | 89 | 66 | 0 |
| Medium | 161 | 136 | 15 |
| Low | 28 | 25 | 3 |

- Fixed by the Debian security-update layer: util-linux family (deb12u4), libc6/libc-bin
  (deb12u15), libpam (deb12u3), zlib1g (deb12u1).
- The 3 Criticals (CVE-2026-5450 libc6/libc-bin, CVE-2025-7458 libsqlite3-0) and every remaining
  High are marked by Debian as `wont-fix` or `not-fixed`: no patched bookworm package exists.
  The application does not use SQLite (PostgreSQL only); libc is unavoidable on this base.
- Remaining Mediums with a fix: `pip 25.0.1` (build-time tool; the runtime never runs pip) and
  version-range matches on the `python3.12` binary whose listed fixes are in 3.13+/3.14+ branches
  (Grype cannot see 3.12 backports; verify against the 3.12.16 changelog before acting).

Owner decision (not taken here): move the base to `python:3.12-slim-trixie` (Debian 13) to drop
the bookworm `wont-fix` backlog. It changes glibc and system libraries, so it needs its own
image build, full test run and staging soak.

Reproduce:

```bash
pip-audit --strict --no-deps --disable-pip -r requirements/runtime.lock
docker build -t ahcp:scan .
docker run --rm -v /var/run/docker.sock:/var/run/docker.sock anchore/grype:latest ahcp:scan
```
