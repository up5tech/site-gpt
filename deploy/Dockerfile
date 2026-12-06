# syntax=docker/dockerfile:1
#
# One immutable image for both deploy units (V6-40, D2).
#
# The API and the worker are separate deploy units built from the SAME commit
# and the SAME image — only the command differs:
#
#   API:    uvicorn site_gpt.app.main:app --host 0.0.0.0 --port 8000
#   Worker: python -m site_gpt.app.worker
#
# so a rolling replacement swaps both halves of one artifact and the worker
# can never run a different build from the API it shares a database with.
#
# The image is the backend only. The SPA is built separately (npm) and served
# from a CDN (D2); it is not baked into this image.

# The Python version is the one this repository records in .python-version
# (3.13.13). Keep the two in step: the lock file is resolved for it.
ARG PYTHON_VERSION=3.13.13
# uv is pinned so the install step is reproducible too. 0.11.13 is the version
# this repository is developed and verified with.
ARG UV_VERSION=0.11.13

FROM ghcr.io/astral-sh/uv:${UV_VERSION} AS uv

# ---------------------------------------------------------------------------
# Builder: resolve the dependencies from the committed lock file.
# ---------------------------------------------------------------------------
FROM python:${PYTHON_VERSION}-slim-bookworm AS builder

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /app

# Dependencies first, so a source change does not reinstall the world.
# `--locked` asserts that uv.lock still matches pyproject.toml and installs
# exactly what it pins (it never rewrites the lock); `--frozen` is the
# alternative for a lock file that is known to be current. The two cannot be
# combined — uv rejects that pair.
COPY pyproject.toml uv.lock README.md ./
RUN --mount=from=uv,source=/uv,target=/usr/local/bin/uv \
    uv sync --locked --no-install-project --no-dev

# The application itself. The layout under the working directory is part of
# the contract: `api/routes.py` serves the widget from the relative path
# ./src/site_gpt/app/scripts/widget.js and `alembic.ini` resolves ./alembic,
# so both trees have to sit next to the working directory root.
COPY src ./src
COPY alembic ./alembic
COPY alembic.ini ./
RUN --mount=from=uv,source=/uv,target=/usr/local/bin/uv \
    uv sync --locked --no-dev

# ---------------------------------------------------------------------------
# Runtime: the same image, without the build tooling.
# ---------------------------------------------------------------------------
FROM python:${PYTHON_VERSION}-slim-bookworm AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/app/.venv/bin:${PATH}" \
    APP_HOME=/app

# A dedicated unprivileged account. Nothing in the image needs root, and the
# upload directory is the one path the application writes to.
RUN groupadd --gid 10001 app \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin app

WORKDIR /app

COPY --from=builder /app/.venv /app/.venv
COPY --from=builder /app/src /app/src
COPY --from=builder /app/alembic /app/alembic
COPY --from=builder /app/alembic.ini /app/alembic.ini
COPY --from=builder /app/pyproject.toml /app/pyproject.toml

# The uploaded bytes live in object storage (D2), reached through the storage
# adapter (`services/storage.py`), so a deployment needs no upload volume: the
# API and the worker address the same bucket over the private network. This
# directory is the local backend's fallback — the development default and the
# local backend's root — so it is still created and owned by the
# unprivileged account.
RUN mkdir -p /app/uploads && chown -R app:app /app/uploads

USER app

# The API's port is not published to the host: the ingress is the only public
# entry point (see deploy/docker-compose.yml).
EXPOSE 8000

# Liveness only: `/health/live` touches no dependency, so a merely degraded
# process (Redis down) is never restarted in a crash loop. Readiness is
# `/health/ready` — 503 only when the database is unreachable.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request, sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health/live', timeout=3).status == 200 else 1)"

# The API is the default deploy unit. The worker overrides the command with
# `python -m site_gpt.app.worker` and disables this health check, because the
# worker has no HTTP listener to probe.
CMD ["uvicorn", "site_gpt.app.main:app", "--host", "0.0.0.0", "--port", "8000"]
