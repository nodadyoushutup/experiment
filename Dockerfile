# syntax=docker/dockerfile:1
#
# Bidwatch — Stage 3 image (DESIGN.md §2, §6, §7; README ground rule 2).
#
# One language, one dependency file, one image (DESIGN.md §2): the pinned
# `requirements.txt` from Stage 2 goes into a venv on `python:3.12-slim`, the
# Flask app package is copied in, and `gunicorn` serves the WSGI entrypoint
# `bidwatch:app` on `BIDWATCH_PORT` as an unprivileged user, with the SQLite
# database living on the `/data` volume (`BIDWATCH_DB_PATH`).
#
# Build from the repo root:
#   docker build -t bidwatch:local .
# Run (compose does this for the human; DESIGN.md §7):
#   docker run --rm -p 8080:8080 -v bidwatch-data:/data bidwatch:local
#
# The app is never started by the agent — tests are the verification loop
# (README ground rule 3, DESIGN.md §5: `python -m pytest tests/ -v`).

FROM python:3.12-slim

# --- runtime defaults (every value is overridable; DESIGN.md §6) ------------
# `BIDWATCH_PORT` / `BIDWATCH_DB_PATH` / `BIDWATCH_LOG_LEVEL` carry the §6
# defaults so the image is runnable on its own; compose layers `.env` on top.
# `BIDWATCH_SWEEP_AUTOSTART` is the documented config extension (app/config.py)
# that starts the background sweep worker — the container is the one place the
# worker should run, so the image turns it on and `.env` can override it.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    BIDWATCH_PORT=8080 \
    BIDWATCH_DB_PATH=/data/bidwatch.db \
    BIDWATCH_LOG_LEVEL=info \
    BIDWATCH_SWEEP_AUTOSTART=true

# --- non-root account owning the app and the data volume --------------------
# Explicit UID/GID 1001 (not a `--system` account, whose uid range is <1000) so
# a mounted volume can be pre-chowned by the host if needed.
RUN groupadd --gid 1001 bidwatch \
 && useradd --uid 1001 --gid 1001 --no-log-init \
        --create-home --shell /usr/sbin/nologin bidwatch

WORKDIR /srv/bidwatch

# --- pinned dependencies in a venv (DESIGN.md §2, §7) ----------------------
# Copied and installed before the source so a code-only change reuses the
# dependency layer. The venv is owned by the app user so `pip`/gunicorn work
# without root once `USER bidwatch` is in effect.
RUN python -m venv /srv/bidwatch/.venv
ENV PATH="/srv/bidwatch/.venv/bin:${PATH}"
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# --- application source + WSGI entrypoint ----------------------------------
# `app/` is the Flask package (`create_app` factory, routes, templates,
# static). The generated shim is what gunicorn imports: module `bidwatch`
# exposing `app` (`bidwatch:app`, DESIGN.md §7) — it re-exports the module-level
# `app = create_app()` WSGI application from `app/__init__.py`.
COPY app/ ./app/
RUN printf '%s\n' \
        '"""WSGI entrypoint: gunicorn serves ``bidwatch:app`` (DESIGN.md §7)."""' \
        '' \
        'from app import app  # noqa: F401  (module-level WSGI application)' \
        > bidwatch.py

# --- data volume + ownership ----------------------------------------------
# `BIDWATCH_DB_PATH` defaults to /data/bidwatch.db; the volume is where the
# SQLite file (and its -journal/WAL sidecars) persists across container runs.
# A fresh named volume inherits this directory's ownership (uid/gid 1001), so
# the non-root user can write it. A *bind* mount is owned by the host instead:
# `chown 1001:1001 <dir>` it first, or SQLite cannot create the database file
# and the app fails to start. (`/data` itself must exist — the factory's
# `/data` → repo-local fallback only triggers when the directory is missing.)
RUN mkdir -p /data \
 && chown -R bidwatch:bidwatch /srv/bidwatch /data
VOLUME ["/data"]

USER bidwatch

# Container-facing port; must match BIDWATCH_PORT (DESIGN.md §6).
EXPOSE 8080

# --- serve ----------------------------------------------------------------
# A single gunicorn worker with threads: the app holds one shared SQLite
# connection and starts the sweep worker in-process, so extra worker processes
# would mean duplicate sweeps over the same database. All logs to stdout/stderr
# so `docker logs` shows them. `BIDWATCH_PORT` is expanded at container start
# (shell form), and `exec` keeps gunicorn as PID 1 so signals reach it.
CMD exec gunicorn \
    --bind 0.0.0.0:${BIDWATCH_PORT:-8080} \
    --workers ${BIDWATCH_WORKERS:-1} \
    --threads ${BIDWATCH_THREADS:-4} \
    --timeout ${BIDWATCH_TIMEOUT:-60} \
    --access-logfile - \
    --error-logfile - \
    bidwatch:app
