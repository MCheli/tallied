# Tallied — Multi-stage Docker build
# Stage 1: Build Vue frontend (Node.js)
# Stage 2: Production Python server (FastAPI + Gunicorn + static files)
#
# Build:  docker build -t tallied .
# Run:    docker run -p 8000:8000 --env-file backend/.env tallied
#
# ── Required Environment Variables ──────────────────────────────────────────
#   DATABASE_URL              PostgreSQL connection string
#   FINANCE_SECRET_KEY        JWT signing key (generate with: python3 -c "import secrets; print(secrets.token_urlsafe(64))")
#   FINANCE_GOOGLE_CLIENT_ID  Google OAuth client ID
#   FINANCE_GOOGLE_CLIENT_SECRET  Google OAuth client secret
#
# ── Optional Environment Variables ──────────────────────────────────────────
#   FINANCE_ANTHROPIC_API_KEY  Anthropic API key (for AI document parsing)
#   FINANCE_BASE_URL           Public URL (e.g. https://money.markcheli.com)
#   FINANCE_DEV_MODE           Set to "true" for local dev only — NEVER in prod

# ═══════════════════════════════════════════════════════════════════════════════
# Stage 1: Build frontend
# ═══════════════════════════════════════════════════════════════════════════════
# Exact patch pin plus digest: 24.24.0 matches .nvmrc (CI) and is the 2026-12-07 Node security release.
# Dependabot (docker) moves the tag and the digest together.
FROM node:24.24.0-alpine3.24@sha256:0a86784c21bbebb1d901d01fcfb06659da580c0d7e81a712d93e4fa2fb3a89f0 AS frontend-builder

WORKDIR /build
# pnpm at the version in frontend/package.json "packageManager"; this stage is thrown away, so pnpm never reaches the runtime image.
RUN corepack enable && corepack prepare pnpm@10.34.9 --activate
COPY frontend/package.json frontend/pnpm-lock.yaml frontend/.npmrc ./
RUN pnpm install --frozen-lockfile
COPY frontend/ ./
RUN pnpm run build

# ═══════════════════════════════════════════════════════════════════════════════
# Stage 2: Production Python server
# ═══════════════════════════════════════════════════════════════════════════════
FROM python:3.13.18-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

# Labels
LABEL org.opencontainers.image.title="Tallied"
LABEL org.opencontainers.image.description="Personal Finance Dashboard"
LABEL org.opencontainers.image.source="https://github.com/MCheli/tallied"

WORKDIR /app

# Install system deps (libpq for psycopg2). apt-get upgrade takes Debian security fixes.
# No curl: the HEALTHCHECK below and the homelab compose healthchecks use Python.
RUN apt-get update && apt-get upgrade -y && apt-get install -y --no-install-recommends \
    libpq5 \
    && rm -rf /var/lib/apt/lists/*

# Install Python deps from the pinned lockfile (backend/uv.lock, gunicorn included, dev group excluded), so a
# rebuild never pulls new library versions. They go into the system interpreter (/usr/local), as before, so
# `python`, `alembic` and `gunicorn` resolve exactly as they did; --inexact leaves the base image's own packages alone.
# uv is bind-mounted for this step only and never lands in the image.
# Then pip itself is removed: nothing uses it at runtime, and its vendored msgpack, urllib3 and setuptools are what
# image scanners flag (the newest pip still vendors setuptools 70.3.0).
COPY backend/pyproject.toml backend/uv.lock ./
RUN --mount=from=ghcr.io/astral-sh/uv:0.13.13@sha256:b22461f453ec935bce4a4c3f81f6a0b108868936a28d19ba268187a561bb27af,source=/uv,target=/bin/uv \
    UV_PROJECT_ENVIRONMENT=/usr/local UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never \
    uv sync --frozen --no-dev --no-install-project --inexact --no-cache \
    && rm pyproject.toml uv.lock \
    && python -m pip uninstall -y pip

# Copy backend code
COPY backend/ ./backend/

# Copy built frontend
COPY --from=frontend-builder /build/dist ./static/

# Copy scripts and fixtures (for seeding)
COPY scripts/ ./scripts/
COPY fixtures/ ./fixtures/

# Copy alembic config and entrypoint
COPY backend/alembic.ini ./backend/alembic.ini
COPY backend/entrypoint.sh ./backend/entrypoint.sh

# Create non-root user
RUN groupadd --gid 1000 tallied && \
    useradd --uid 1000 --gid tallied --shell /bin/bash --create-home tallied && \
    mkdir -p /app/data && \
    chown -R tallied:tallied /app

USER tallied

# Environment
ENV PYTHONPATH=/app/backend
ENV PYTHONUNBUFFERED=1

# Health check
HEALTHCHECK --interval=30s --timeout=10s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/api/v1/health', timeout=5)" || exit 1

EXPOSE 8000

# Run migrations then start Gunicorn
CMD ["bash", "/app/backend/entrypoint.sh"]
