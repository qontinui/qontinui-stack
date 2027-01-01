# syntax=docker/dockerfile:1.7.1@sha256:a57df69d0ea827fb7266491f2813635de6f17269be881f696fbfdf2d83dda33e
# released: 2024-04-25 pinned: 2026-11-22
#
# qontinui canonical-DB migrator — one-shot `alembic upgrade head`.
#
# Build context: D:/qontinui-root/  (the parent of qontinui-stack/, qontinui-web/,
# and qontinui-schemas/). docker-compose.yml sets `build.context: ..` so all
# three sibling repos are visible to COPY.
#
# Why a build-time COPY instead of a runtime bind-mount:
#   - Self-contained image works in CI/cloud where the host doesn't have
#     qontinui-web/ checked out next to qontinui-stack/.
#   - Reproducible: the same image always loads the same alembic chain and
#     model graph; no "works on my machine" drift from the host filesystem.
#   - Layer cache invalidates only on the directories we actually copy
#     (qontinui-web/backend/{alembic,app}, qontinui-schemas/), not on the
#     entire qontinui-root tree.
#
# Why we don't `poetry install --only main` against qontinui-web/backend:
#   that env holds the whole web service, and applying alembic migrations needs
#   only a small part of it. (Until 2026-05-17 it also pulled the `qontinui` ML
#   library, with ~3 GB of torch and CUDA.) We instead use a curated `migrator/pyproject.toml`
#   that lists exactly the deps env.py + the model graph need (see that file's
#   header comment for the rationale). Image stays well under the 500 MB target.

# Digest-pinned (plan 2026-11-22-fetches-stop-depending-on-upstreams D5;
# scripts/tests/test_image_pins.py): 3.12.15 is the newest 3.12-slim build
# outside the 14-day cooldown on the pin date.
# released: 2026-10-22 pinned: 2026-11-22
FROM python:3.12.15-slim@sha256:a0f57064cbdcd6285fa45f51237ab0b35ea8ebaed06a1f5973e89e19dfb86704 AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    POETRY_NO_INTERACTION=1 \
    POETRY_VIRTUALENVS_CREATE=false \
    POETRY_CACHE_DIR=/tmp/poetry-cache

# psycopg2-binary ships its own libpq, so we don't need libpq-dev.
# Slim image already has libstdc++ which pgvector's wheel needs.
# `tini` gives us correct PID-1 signal handling for a one-shot.
RUN apt-get update \
    && apt-get install -y --no-install-recommends tini curl \
    && rm -rf /var/lib/apt/lists/*

# Poetry and its own packages, every one pinned with hashes (the file's header
# says how to regenerate it). Poetry 2.4.0 is the first that honours the release
# age in migrator/poetry.toml, so the version here is at least that.
COPY qontinui-stack/migrator/poetry-requirements.txt /tmp/poetry-requirements.txt
RUN pip install --no-cache-dir --require-hashes -r /tmp/poetry-requirements.txt

WORKDIR /app

# ---- Layer 1: qontinui-schemas (path dep target) ------------------------------
# qontinui-schemas changes far less often than qontinui-web/backend/app, so
# COPY it first to keep its layer cached across most rebuilds.
COPY qontinui-schemas/pyproject.toml /qontinui-schemas/pyproject.toml
COPY qontinui-schemas/README.md /qontinui-schemas/README.md
COPY qontinui-schemas/src /qontinui-schemas/src

# ---- Layer 2: migrator pyproject + lock + dep install -------------------------
# Copy only the dep manifest and its lock first so `poetry install` can be
# cached when neither changed. With the lock here it installs exactly those
# versions; without it, it would resolve from PyPI at every build.
COPY qontinui-stack/migrator/pyproject.toml /app/pyproject.toml
COPY qontinui-stack/migrator/poetry.lock /app/poetry.lock

# `--no-root` because this isn't a real package (package-mode=false anyway).
# `--only main` keeps dev deps out (none defined today, but defensive).
# `pip check` because Poetry does not notice that a qontinui-schemas dependency
# is missing from the lock, or needs a newer version than it has. It cannot see
# one that Poetry's own packages happen to supply; the test in qontinui-schemas
# (tests/test_runtime_dependencies.py) can.
RUN poetry install --no-root --only main \
    && pip check \
    && rm -rf /tmp/poetry-cache

# ---- Layer 3: alembic config + migration scripts ------------------------------
# alembic.ini and alembic/ change when new revisions land — copy after deps
# so a new revision doesn't bust the install layer.
COPY qontinui-web/backend/alembic.ini /app/alembic.ini
COPY qontinui-web/backend/alembic /app/alembic

# ---- Layer 4: app/ (model graph) ---------------------------------------------
# The single most-churned source — copy last so other layers stay cached on
# unrelated app changes.
COPY qontinui-web/backend/app /app/app

# ---- Entrypoint --------------------------------------------------------------
# Strip CR before chmod: docker build copies the working tree, not the git blob.
# On a Windows checkout with core.autocrlf=true the .sh arrives CRLF despite the
# repo's `*.sh eol=lf` .gitattributes, and tini then fails with
# `exec /entrypoint.sh failed: No such file or directory` (shebang -> /bin/sh\r).
COPY qontinui-stack/migrator/entrypoint.sh /entrypoint.sh
RUN sed -i 's/\r$//' /entrypoint.sh && chmod +x /entrypoint.sh

# ---- Healthcheck script (alembic-status sidecar) -----------------------------
# Long-running observers reuse this image with `command: ["sleep", "infinity"]`
# and a docker healthcheck that calls /alembic_at_head.sh. See
# qontinui-stack/docker-compose.yml `alembic-status` service.
COPY qontinui-stack/migrator/alembic_at_head.sh /alembic_at_head.sh
RUN sed -i 's/\r$//' /alembic_at_head.sh && chmod +x /alembic_at_head.sh

# Smoke-check at build time: the model graph must import cleanly. If a future
# qontinui-web change adds an import that needs a dep we don't ship, this
# fails the build instead of erroring at `docker compose up` time.
RUN python -c "import sys; sys.path.insert(0, '/app'); from app.db.base_class import *; print('model graph loaded')"

ENTRYPOINT ["/usr/bin/tini", "--", "/entrypoint.sh"]
