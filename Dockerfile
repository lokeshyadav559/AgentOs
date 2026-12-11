# syntax=docker/dockerfile:1
# AgentOS — multi-stage image.
# Build stage: install web deps + compile the React SPA.
# Runtime stage: python:3.12-slim + production Python deps + compiled web assets.
# Data (SQLite DB, vault keys, blobs, work dirs) lives in /data.

# ── build: compile React SPA ──────────────────────────────────────────────────
FROM node:22-bookworm-slim AS web-build
ENV PNPM_HOME=/pnpm
RUN npm install -g pnpm@11.7.0
WORKDIR /app

COPY package.json pnpm-lock.yaml pnpm-workspace.yaml ./
COPY apps/web/package.json apps/web/
RUN pnpm install --frozen-lockfile

COPY apps/web ./apps/web
RUN cd apps/web && pnpm build

# ── runtime ───────────────────────────────────────────────────────────────────
FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    AGENTOS_DATA_DIR=/data \
    PORT=3000

WORKDIR /app

# System deps for cryptography / aiosqlite native extensions; git for session
# repo clones; tzdata for cron timezones.
RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential libffi-dev git tzdata \
    && rm -rf /var/lib/apt/lists/*

# Python package + pinned dependencies (pyproject.toml). The source must be
# present for the wheel build: hatch packages ["agentos"].
COPY pyproject.toml ./
COPY agentos ./agentos
RUN pip install --no-cache-dir .

# Compiled React SPA from web-build stage.
COPY --from=web-build /app/apps/web/dist ./apps/web/dist

# Docker CLI only (no daemon): with the host's Docker socket mounted, agent
# shell sandboxes run as sibling containers. Without it, the shell is off.
COPY --from=docker:27-cli /usr/local/bin/docker /usr/local/bin/docker

# Unprivileged user; /data is the only writable path at runtime.
RUN useradd --system --uid 10001 --create-home agentos \
    && mkdir -p /data \
    && chown -R agentos:agentos /data
USER agentos

VOLUME ["/data"]
EXPOSE 3000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import urllib.request; r=urllib.request.urlopen('http://127.0.0.1:${PORT:-3000}/api/health'); exit(0 if r.status==200 else 1)"

CMD ["python", "-m", "agentos.api.server"]
