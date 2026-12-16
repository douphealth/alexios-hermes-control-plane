# Runtime: pinned base image + Debian security updates, hash-locked dependencies, non-root user.
FROM python:3.12.16-slim-bookworm AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
# Debian security updates published after the base image was built (scan: docs/production/
# SECURITY_SCAN.md). The base tag stays pinned; this layer only applies bookworm-security fixes.
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*
RUN useradd --create-home --uid 10001 appuser \
    && mkdir -p /var/lib/ahcp/backups \
    && chown -R appuser:appuser /var/lib/ahcp
COPY requirements/runtime.lock ./requirements/runtime.lock
RUN pip install --require-hashes --no-deps -r requirements/runtime.lock
COPY pyproject.toml README.md ./
COPY src ./src
COPY db ./db
RUN pip install --no-deps . && pip check
USER appuser
CMD ["ahcp-api"]
