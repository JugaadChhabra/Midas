# syntax=docker/dockerfile:1
#
# Layers run from least to most often changed, so a change rebuilds only what
# comes after it: system packages, the ML stack, the app's Python deps, then
# bootstrap SQL, migrations, scripts and the app code last.
FROM python:3.13-slim AS base

WORKDIR /app

# ffmpeg: used by the shorts cutter (clip extraction/encoding) and app/keyframes.py.
#
# postgresql-client-16: app/backup.py shells out to pg_dump for the nightly NAS
# snapshot, and app/provision.py shells out to psql to restore it. The major
# version must EQUAL the server's (pg16, see docker-compose.yml) — not merely be
# >= it, which is the easy mistake:
#
#   older than the server -> pg_dump refuses to run. Loud, harmless.
#   NEWER than the server -> pg_dump runs fine and writes a dump the server
#     cannot replay. pg_dump 18 emits `SET transaction_timeout = 0`, a pg17
#     parameter, and the restore dies on line 13. Nothing fails until the day
#     someone actually needs the backup.
#
# From apt.postgresql.org, because Debian trixie carries only -17: pinning to
# the server's major is the requirement, so the repo that has every major is the
# right answer rather than taking whatever the base image happens to ship.
ARG PG_MAJOR=16
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl gnupg \
    && install -d /usr/share/postgresql-common/pgdg \
    && curl -fsSL -o /usr/share/postgresql-common/pgdg/apt.postgresql.org.asc \
        https://www.postgresql.org/media/keys/ACCC4CF8.asc \
    && echo "deb [signed-by=/usr/share/postgresql-common/pgdg/apt.postgresql.org.asc] \
https://apt.postgresql.org/pub/repos/apt $(. /etc/os-release && echo $VERSION_CODENAME)-pgdg main" \
        > /etc/apt/sources.list.d/pgdg.list \
    && apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    "postgresql-client-${PG_MAJOR}" \
    && rm -rf /var/lib/apt/lists/* \
    && pg_dump --version && psql --version \
    && [ "$(pg_dump --version | sed -E 's/.* ([0-9]+).*/\1/')" = "${PG_MAJOR}" ] \
    && [ "$(psql --version | sed -E 's/.* ([0-9]+).*/\1/')" = "${PG_MAJOR}" ]

# NOTE: Deno was installed here solely as the JS runtime for yt-dlp's "n"-challenge
# solver in the retired YouTube-URL shorts download flow. Removed with that flow.
# To revive it, restore the Deno install step and the yt-dlp/bgutil deps below.

# pip's download cache lives in a BuildKit cache mount, not in the image, so a
# rebuilt pip layer reuses the wheels it already downloaded (torch is ~200 MB).
# The cache mount is local to the builder: CI (fresh runner) downloads again,
# but it still reuses the layers stored in the gha cache.

# Local shorts cutter ML stack (CPU-only, see docs Phase A). torch first, from
# the CPU wheel index, so the image doesn't pull ~2 GB of unused CUDA libs. It
# takes its pins from here rather than a file, so no COPY comes before it and
# no requirements edit rebuilds it. Keep them equal to requirements-ml.txt: if
# they differ, the next step reinstalls torch from PyPI, CUDA build included.
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install torch==2.12.1 torchvision==0.27.1 torchaudio==2.11.0 \
        --index-url https://download.pytorch.org/whl/cpu

# The rest of the ML stack. It changes less often than the app's deps, so it
# comes before them: a requirements.txt edit no longer reinstalls it.
COPY requirements-ml.txt .
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install -r requirements-ml.txt

COPY requirements.txt .
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install -r requirements.txt

RUN mkdir -p /app/storage/keyframes /app/shorts_cache /app/logs

# app/provision.py applies these around the empty-database restore: 000_roles.sql
# before it (a pg_dump carries no roles, but the dump's GRANTs name anon and
# service_role) and the rest after. It resolves them at /app/supabase/bootstrap,
# so the image has to carry them — without this the self-restore dies on a bare
# FileNotFoundError and the app never starts. Migrations are deliberately NOT
# copied; those are applied from the host by scripts/apply_migrations.py.
COPY supabase/bootstrap ./supabase/bootstrap

# The deploy machine has no git checkout — only .env, docker-compose.yml, and the
# .bat files, hand-carried. So it had no way to apply a migration to a database
# that already has data: its schema had only ever arrived via a NAS restore, and
# that path is skipped once the database is populated. Shipping the migrations and
# scripts makes the container able to migrate itself:
#
#   docker compose exec midas python -m scripts.apply_migrations --status
#   docker compose exec midas python -m scripts.apply_migrations
#
# apply_migrations records each file in schema_migrations by name + sha256, so
# doing it this way keeps the bookkeeping honest — piping the .sql in by hand
# would apply the change and leave the ledger claiming it never happened.
COPY supabase/migrations ./supabase/migrations
COPY scripts ./scripts

# Last: the app code changes on almost every commit.
COPY app ./app

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD python -c "import httpx; httpx.get('http://localhost:8000/health', timeout=5.0)" || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
